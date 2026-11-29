import { compositionFields } from './registry';

@compositionFields('value')
export class VarNode {
    static get type() {
        return 'var';
    }
}
