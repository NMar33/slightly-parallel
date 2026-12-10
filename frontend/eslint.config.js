import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'

// A submitting form with constrained fields must render its error inside the app.
const controls = new Set(['input', 'Input', 'select', 'textarea'])
const constrained = new Set(['required', 'pattern', 'minLength', 'min', 'max', 'step'])
const typed = new Set(['number', 'email', 'url', 'date', 'datetime-local', 'month', 'time', 'week'])
const attribute = (node, name) => node.attributes.find(a => a.type === 'JSXAttribute' && a.name.name === name)
const value = attr => attr?.value?.value ?? attr?.value?.expression?.value

const formValidation = {
  meta: { type: 'problem', messages: { native: 'Add noValidate to this form and show its validation errors inline.' }, schema: [] },
  create(context) {
    const reported = new Set()
    return {
      JSXOpeningElement(node) {
        if (!controls.has(node.name.name)) return
        const type = value(attribute(node, 'type'))
        if (type === 'range' || type === 'hidden') return
        if (!typed.has(type) && !node.attributes.some(a => a.type === 'JSXAttribute' && constrained.has(a.name.name) && value(a) !== false)) return
        const form = context.sourceCode.getAncestors(node).reverse()
          .find(p => p.type === 'JSXElement' && p.openingElement.name.name === 'form')?.openingElement
        if (!form || reported.has(form)) return
        const optOut = attribute(form, 'noValidate')
        if (optOut && (!optOut.value || value(optOut) === true)) return
        reported.add(form)
        context.report({ node: form, messageId: 'native' })
      },
    }
  },
}

// Correctness only: no formatting rules. The hooks rules are errors because a
// missing effect dependency is a stale closure, not a matter of style.
export default tseslint.config(
  { ignores: ['dist', 'node_modules'] },
  {
    files: ['src/**/*.{ts,tsx}'],
    extends: [js.configs.recommended, ...tseslint.configs.recommended],
    languageOptions: {
      ecmaVersion: 2022,
      globals: globals.browser,
    },
    linterOptions: {
      reportUnusedDisableDirectives: 'error',
    },
    plugins: {
      'react-hooks': reactHooks,
      'react-refresh': reactRefresh,
      sp: { rules: { 'inline-validation': formValidation } },
    },
    rules: {
      'react-hooks/rules-of-hooks': 'error',
      'react-hooks/exhaustive-deps': 'error',
      'sp/inline-validation': 'error',
      // Off: files here keep their hooks and helpers beside the component, and
      // this rule is about hot-reload speed, not correctness.
      'react-refresh/only-export-components': 'off',
      // A name the component forgot to define resolves to the browser's own
      // global (close, open, name, status …) and type-checks: the note's
      // close button called window.close() and did nothing.
      'no-restricted-globals': ['error',
        'close', 'open', 'name', 'status', 'event', 'origin', 'parent', 'self', 'top',
        'print', 'stop', 'find', 'blur', 'focus', 'scroll', 'length', 'closed', 'opener',
        'confirm', 'alert', 'prompt', 'history', 'location', 'screen', 'external', 'frames'],
      // English prose in an interpolated accessible label bypasses the translation catalogue.
      'no-restricted-syntax': ['error', {
        selector: 'JSXAttribute[name.name=/^(aria-label|title)$/] > JSXExpressionContainer > TemplateLiteral > TemplateElement[value.raw=/[A-Za-z]{2,} [A-Za-z]{2,}/]',
        message: 'Translate the label with t() and named placeholders.',
      }],
      'no-unused-vars': 'off',
      '@typescript-eslint/no-unused-vars': ['error', {
        argsIgnorePattern: '^_',
        varsIgnorePattern: '^_',
        caughtErrors: 'none',
        ignoreRestSiblings: true,
      }],
    },
  },
)
